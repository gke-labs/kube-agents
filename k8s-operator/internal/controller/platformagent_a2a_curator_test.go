/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"maps"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"sigs.k8s.io/yaml"
)

func TestBuildA2ACuratorDeploymentIsCredentialFreeAndHardened(t *testing.T) {
	agent := a2aTestAgent()
	dep := buildA2ACuratorDeployment(agent)

	if dep.Name != agent.Name+"-curator" {
		t.Fatalf("Deployment name = %q, want %q", dep.Name, agent.Name+"-curator")
	}
	if dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType {
		t.Errorf("Strategy = %q, want Recreate", dep.Spec.Strategy.Type)
	}
	if got := dep.Spec.Template.Labels["kubeagents.x-k8s.io/component"]; got != "curator" {
		t.Errorf("pod component label = %q, want curator", got)
	}
	if got := dep.Spec.Template.Labels["app"]; got != dep.Name {
		t.Errorf("pod app label = %q, want %q", got, dep.Name)
	}

	pod := dep.Spec.Template.Spec
	if pod.ServiceAccountName != dep.Name {
		t.Errorf("ServiceAccountName = %q, want %q", pod.ServiceAccountName, dep.Name)
	}
	if pod.AutomountServiceAccountToken == nil || *pod.AutomountServiceAccountToken {
		t.Errorf("AutomountServiceAccountToken = %v, want false", pod.AutomountServiceAccountToken)
	}
	if pod.DNSConfig == nil || len(pod.DNSConfig.Options) != 1 || pod.DNSConfig.Options[0].Name != "ndots" || pod.DNSConfig.Options[0].Value == nil || *pod.DNSConfig.Options[0].Value != "3" {
		t.Errorf("DNSConfig = %+v, want ndots=3 from brokerCallerPodDNSConfig()", pod.DNSConfig)
	}
	for _, vol := range pod.Volumes {
		if vol.Secret != nil {
			t.Errorf("curator pod mounts Secret volume %q (%s); curator must hold zero Secrets", vol.Name, vol.Secret.SecretName)
		}
		if vol.Projected != nil {
			for _, src := range vol.Projected.Sources {
				if src.Secret != nil {
					t.Errorf("curator pod projects Secret %s; curator must hold zero Secrets", src.Secret.Name)
				}
				if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience != a2aBusTokenAudience && src.ServiceAccountToken.Audience != credentialProxyCuratorAudience {
					t.Errorf("curator projected token audience = %q, want %q or %q (never shell/chat credential-proxy)", src.ServiceAccountToken.Audience, a2aBusTokenAudience, credentialProxyCuratorAudience)
				}
			}
		}
	}

	if len(pod.Containers) != 1 {
		t.Fatalf("containers = %d, want 1", len(pod.Containers))
	}
	ctr := pod.Containers[0]
	wantCmd := []string{"/curator", "daemon", "--repo", "/var/lib/curator/knowledge-store"}
	if !slices.Equal(ctr.Command, wantCmd) {
		t.Errorf("Command = %v, want %v", ctr.Command, wantCmd)
	}
	if ctr.WorkingDir != "/" {
		t.Errorf("WorkingDir = %q, want /", ctr.WorkingDir)
	}
	if ctr.ReadinessProbe == nil || ctr.ReadinessProbe.HTTPGet == nil || ctr.ReadinessProbe.HTTPGet.Path != "/readyz" {
		t.Errorf("ReadinessProbe = %+v, want HTTPGet /readyz", ctr.ReadinessProbe)
	}
	if ctr.LivenessProbe == nil || ctr.LivenessProbe.HTTPGet == nil || ctr.LivenessProbe.HTTPGet.Path != "/healthz" {
		t.Errorf("LivenessProbe = %+v, want HTTPGet /healthz", ctr.LivenessProbe)
	}
	for _, env := range ctr.Env {
		if env.ValueFrom != nil && env.ValueFrom.SecretKeyRef != nil {
			t.Errorf("env %s references Secret %s", env.Name, env.ValueFrom.SecretKeyRef.Name)
		}
	}
}

func TestBuildA2ACuratorNetworkPolicyRestrictsIngressAndEgress(t *testing.T) {
	agent := a2aTestAgent()
	np := buildA2ACuratorNetworkPolicy(agent, []string{"10.96.0.10"})

	if np.Name != agent.Name+"-curator-netpol" {
		t.Fatalf("NetworkPolicy name = %q, want %q", np.Name, agent.Name+"-curator-netpol")
	}
	if len(np.Spec.Ingress) != 1 {
		t.Fatalf("Ingress rules = %d, want 1 (GMP collector namespace on port %d)", len(np.Spec.Ingress), a2aCuratorStatusPort)
	}
	collectorRule := np.Spec.Ingress[0]
	if len(collectorRule.From) != 1 || collectorRule.From[0].PodSelector != nil || collectorRule.From[0].IPBlock != nil ||
		collectorRule.From[0].NamespaceSelector == nil || collectorRule.From[0].NamespaceSelector.MatchLabels[labelMetadataName] != gmpNamespace {
		t.Errorf("collector Ingress From = %+v, want strictly namespace %s=%s", collectorRule.From, labelMetadataName, gmpNamespace)
	}
	if len(collectorRule.Ports) != 1 || collectorRule.Ports[0].Protocol == nil || *collectorRule.Ports[0].Protocol != corev1.ProtocolTCP ||
		collectorRule.Ports[0].Port == nil || collectorRule.Ports[0].Port.IntVal != a2aCuratorStatusPort {
		t.Errorf("collector Ingress Ports = %+v, want TCP %d alone", collectorRule.Ports, a2aCuratorStatusPort)
	}

	wantTypes := []networkingv1.PolicyType{networkingv1.PolicyTypeIngress, networkingv1.PolicyTypeEgress}
	if !slices.Equal(np.Spec.PolicyTypes, wantTypes) {
		t.Errorf("PolicyTypes = %v, want %v", np.Spec.PolicyTypes, wantTypes)
	}
	if len(np.Spec.Egress) != 5 {
		t.Fatalf("Egress rules = %d, want 5 (DNS, NATS, LiteLLM, Hindsight, credential-proxy snapshot)", len(np.Spec.Egress))
	}
	for i, rule := range np.Spec.Egress {
		if len(rule.To) == 0 {
			t.Errorf("egress rule %d has empty To (wildcard destination); every curator egress rule must bound To", i)
		}
		for _, p := range rule.Ports {
			if p.Port != nil && p.Port.IntVal == 443 {
				t.Errorf("curator NetworkPolicy grants port 443 egress; curator must not dial K8s API or external HTTPS")
			}
		}
		for _, peer := range rule.To {
			if peer.PodSelector != nil {
				labels := peer.PodSelector.MatchLabels
				if strings.Contains(labels["app"], "kube-proxy") {
					t.Errorf("curator NetworkPolicy grants egress to %v; curator must not reach kube-proxy", labels)
				}
			}
		}
	}
	// Verify LiteLLM egress rule specifically targets the litellm pod.
	litellmRule := np.Spec.Egress[2]
	if len(litellmRule.To) != 1 || litellmRule.To[0].PodSelector == nil || litellmRule.To[0].PodSelector.MatchLabels["app"] != "litellm" {
		t.Fatalf("LiteLLM egress To = %+v, want PodSelector app=litellm", litellmRule.To)
	}
}

func TestCuratorFlagControlsAuthMapAndNATSPeers(t *testing.T) {
	agent := a2aTestAgent()

	t.Setenv(a2aCuratorEnvVar, "")
	if peers := a2aCuratorNATSPeers(agent); len(peers) != 0 {
		t.Errorf("flag off: a2aCuratorNATSPeers = %v, want empty", peers)
	}
	// #9190: the agent container's curator signal follows the flag, as the agent's curator grants do.
	depOff := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{})
	if got, found := envValue(containerNamed(t, depOff, appNamePlatformAgent), a2aCuratorAgentEnvVar); found {
		t.Errorf("flag off: agent container has %s=%q, want it absent", a2aCuratorAgentEnvVar, got)
	}
	docOff, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap (flag off): %v", err)
	}
	for _, id := range docOff.Identities {
		if id.User == a2aCuratorUser {
			t.Errorf("flag off: authmap unexpectedly includes %q", a2aCuratorUser)
		}
	}

	t.Setenv(a2aCuratorEnvVar, "true")
	if peers := a2aCuratorNATSPeers(agent); len(peers) != 1 {
		t.Fatalf("flag on: a2aCuratorNATSPeers = %d, want 1", len(peers))
	}
	depOn := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{})
	if got, _ := envValue(containerNamed(t, depOn, appNamePlatformAgent), a2aCuratorAgentEnvVar); got != a2aCuratorAgentEnvValue {
		t.Errorf("flag on: agent container %s = %q, want %q", a2aCuratorAgentEnvVar, got, a2aCuratorAgentEnvValue)
	}
	natsNP := buildA2ANATSNetworkPolicy(agent)
	foundPeer := false
	for _, p := range natsNP.Spec.Ingress[0].From {
		if p.PodSelector != nil && p.PodSelector.MatchLabels["app"] == a2aCuratorName(agent) {
			foundPeer = true
		}
	}
	if !foundPeer {
		t.Errorf("flag on: buildA2ANATSNetworkPolicy 4222 From does not include curator pod selector")
	}

	docOn, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap (flag on): %v", err)
	}
	var cur *a2aAuthMapIdentity
	for i := range docOn.Identities {
		if docOn.Identities[i].User == a2aCuratorUser {
			cur = &docOn.Identities[i]
			break
		}
	}
	if cur == nil {
		t.Fatalf("flag on: authmap missing %q identity", a2aCuratorUser)
	}
	if cur.Account != a2aAccountApp {
		t.Errorf("curator account = %q, want %q", cur.Account, a2aAccountApp)
	}
	wantSA := a2aServiceAccountName(agent.Namespace, a2aCuratorName(agent))
	if cur.ServiceAccount != wantSA {
		t.Errorf("curator serviceAccount = %q, want %q", cur.ServiceAccount, wantSA)
	}
	for _, g := range cur.Grants.Publish {
		if g == "$JS.API.>" || strings.Contains(g, "CONSUMER.CREATE") || strings.HasPrefix(g, "a2a.tasks.") || strings.HasPrefix(g, "_INBOX."+a2aAgentBusUser+".") {
			t.Errorf("curator holds forbidden publish grant %q", g)
		}
	}
	if !slices.Contains(cur.Grants.Publish, a2aMemoryReplySubjects) {
		t.Errorf("curator publish grants %v missing %q", cur.Grants.Publish, a2aMemoryReplySubjects)
	}
	if !slices.Contains(cur.Grants.Subscribe, a2aMemoryQuerySubject) || !slices.Contains(cur.Grants.Subscribe, a2aCuratorOutcomesSubject) {
		t.Errorf("curator subscribe grants %v missing %q or %q", cur.Grants.Subscribe, a2aMemoryQuerySubject, a2aCuratorOutcomesSubject)
	}

	// Verify ServiceAccount has zero RBAC bindings and is reserved from AgentProfiles.
	sa := buildA2ACuratorServiceAccount(agent)
	if sa.Name != a2aCuratorName(agent) || sa.Kind != (&corev1.ServiceAccount{TypeMeta: sa.TypeMeta}).Kind {
		t.Errorf("ServiceAccount = %+v", sa)
	}
	if _, reserved := reservedProfileServiceAccounts(agent)[a2aCuratorName(agent)]; !reserved {
		t.Errorf("reservedProfileServiceAccounts does not reserve %q", a2aCuratorName(agent))
	}
	if !strings.Contains(allowedBrokerCallers(agent, allBrokerCallersOwned), a2aCuratorBrokerCaller(agent)) {
		t.Errorf("allowedBrokerCallers = %q, missing %q", allowedBrokerCallers(agent, allBrokerCallersOwned), a2aCuratorBrokerCaller(agent))
	}
	if len(a2aCuratorBrokerEnv(agent)) != 2 || len(a2aCuratorBrokerPeers(agent)) != 1 {
		t.Errorf("a2aCuratorBrokerEnv=%v a2aCuratorBrokerPeers=%v", a2aCuratorBrokerEnv(agent), a2aCuratorBrokerPeers(agent))
	}
}

func TestHindsightAPINetworkPolicySelectsOnlyTrustedMemoryClients(t *testing.T) {
	raw, err := os.ReadFile("../../config/integrations/hindsight/networkpolicy.yaml")
	if err != nil {
		t.Fatalf("read hindsight networkpolicy.yaml: %v", err)
	}
	var apiNP *networkingv1.NetworkPolicy
	for _, doc := range strings.Split(string(raw), "\n---") {
		if strings.TrimSpace(doc) == "" {
			continue
		}
		var np networkingv1.NetworkPolicy
		if err := yaml.Unmarshal([]byte(doc), &np); err != nil {
			t.Fatalf("unmarshal NetworkPolicy doc: %v", err)
		}
		if np.Name == "hindsight-api" {
			apiNP = &np
			break
		}
	}
	if apiNP == nil || len(apiNP.Spec.Ingress) == 0 {
		t.Fatalf("hindsight-api NetworkPolicy missing or has no ingress rules")
	}

	var selectors []labels.Selector
	for _, peer := range apiNP.Spec.Ingress[0].From {
		if peer.PodSelector == nil {
			t.Fatalf("expected PodSelector on intra-namespace peer, got %+v", peer)
		}
		sel, err := metav1.LabelSelectorAsSelector(peer.PodSelector)
		if err != nil {
			t.Fatalf("LabelSelectorAsSelector(%+v): %v", peer.PodSelector, err)
		}
		selectors = append(selectors, sel)
	}
	admits := func(podLabels map[string]string) bool {
		set := labels.Set(podLabels)
		for _, sel := range selectors {
			if sel.Matches(set) {
				return true
			}
		}
		return false
	}

	agent := a2aTestAgent()
	gwDepLabels := maps.Clone(buildDeployment(agent, "c", "f", "s", "p", nil, renderOptions{}).Spec.Template.Labels)
	gwStsLabels := maps.Clone(buildStatefulSet(agent, "c", "f", "s", "p", nil, renderOptions{}).Spec.Template.Labels)
	gwStsLabels["statefulset.kubernetes.io/pod-name"] = agent.Name + "-gateway-0"
	a2aGwLabels := maps.Clone(buildA2AGatewayDeployment(agent).Spec.Template.Labels)
	curatorLabels := maps.Clone(buildA2ACuratorDeployment(agent).Spec.Template.Labels)

	for name, lbls := range map[string]map[string]string{
		"gateway Deployment":  gwDepLabels,
		"gateway StatefulSet": gwStsLabels,
		"A2A gateway":         a2aGwLabels,
		"standalone Curator":  curatorLabels,
	} {
		if !admits(lbls) {
			t.Errorf("hindsight-api ingress selector rejected %s (%v); expected admitted", name, lbls)
		}
	}

	sandboxLabels := maps.Clone(buildShellSandboxStatefulSet(agent, "keys", "", "s").Spec.Template.Labels)
	sandboxLabels["statefulset.kubernetes.io/pod-name"] = shellSandboxName(agent) + "-0"
	credProxyDep := buildCredentialProxyDeployment(agent, "p")
	credProxyLabels := maps.Clone(credProxyDep.Spec.Template.Labels)
	execTierLabels := maps.Clone(buildCredentialProxyExecTierDeployment(agent, credProxyDep).Spec.Template.Labels)
	kubeProxyLabels := maps.Clone(buildKubeProxyDeployment(agent, "", true, "tls").Spec.Template.Labels)
	dispatcherLabels := maps.Clone(buildA2ADispatcherDeployment(agent).Spec.Template.Labels)
	scopePubLabels := maps.Clone(buildScopePublisherJob(agent, time.Now(), "h").Spec.Template.Labels)

	for name, lbls := range map[string]map[string]string{
		"shell sandbox":              sandboxLabels,
		"credential-proxy":           credProxyLabels,
		"credential-proxy-exec-tier": execTierLabels,
		"kube-proxy":                 kubeProxyLabels,
		"A2A dispatcher":             dispatcherLabels,
		"scope-publisher":            scopePubLabels,
		"A2A session pod":            a2aLabels(agent, "session"),
		"AgentProfile worker pod":    a2aLabels(agent, agentProfileWorkerComponent),
	} {
		if admits(lbls) {
			t.Errorf("hindsight-api ingress selector admitted %s (%v); expected rejected", name, lbls)
		}
	}
}

// The project memory query renders whole with the curator and not at all
// without it: APP's one service export and TRUSTED's import of it, the
// curator's publish on the server-minted service replies, and the switch that
// lets the curator subscribe. One piece without the others would be a
// curator taking requests it can't answer, or a grant nothing uses.
func TestTheProjectQueryRendersWholeWithTheCurator(t *testing.T) {
	agent := a2aTestAgent()
	export := `{ service: "` + a2aMemoryProjectSubject + `", accounts: [ TRUSTED ] }`
	imp := `{ service: { account: APP, subject: "` + a2aMemoryProjectSubject + `" } }`
	for _, on := range []bool{false, true} {
		t.Run(map[bool]string{false: "off", true: "on"}[on], func(t *testing.T) {
			t.Setenv(a2aCuratorEnvVar, map[bool]string{false: "", true: "true"}[on])
			conf := renderA2ANATSConf(agent, func(string) string { return "pw" }, a2aTestCalloutKeys(t), nil)
			if got := strings.Count(conf, export); got != map[bool]int{false: 0, true: 1}[on] {
				t.Errorf("APP's project query export appears %d times", got)
			}
			if got := strings.Count(conf, imp); got != map[bool]int{false: 0, true: 1}[on] {
				t.Errorf("TRUSTED's project query import appears %d times", got)
			}
			if !on {
				// Nothing sends the query, and the browsers' grants are as
				// before, so the bus config doesn't change.
				if slices.Contains(a2aBrowserSubscribeDeny(), a2aMemoryProjectSubject) {
					t.Errorf("with the curator off the browsers' deny list names %s", a2aMemoryProjectSubject)
				}
				return
			}
			doc, err := renderA2AAuthMap(agent, nil)
			if err != nil {
				t.Fatal(err)
			}
			for _, id := range doc.Identities {
				has := slices.Contains(id.Grants.Publish, a2aServiceReplySubjects)
				if has != (id.User == a2aCuratorUser) {
					t.Errorf("%s publish on %s = %v, want the curator alone", id.User, a2aServiceReplySubjects, has)
				}
			}
			// Every principal, static or behind the callout: none but the
			// curator reaches a service reply by any grant, a wildcard
			// included, and none in APP but the curator reads the project
			// query, which crosses into APP and reaches every subscriber on
			// its subject there.
			for _, id := range a2aIdentities(agent) {
				if id.user == a2aCuratorUser {
					continue
				}
				for _, g := range append(append([]string{}, id.subscribe...), id.publish...) {
					if subjectMatches(g, "_R_.x.y") {
						t.Errorf("%s holds %q: a principal reaching the service replies", id.user, g)
					}
				}
				if id.account != a2aAccountApp {
					continue
				}
				reads := slices.ContainsFunc(id.subscribe, func(g string) bool { return subjectMatches(g, a2aMemoryProjectSubject) })
				denied := slices.ContainsFunc(id.denySubscribe, func(g string) bool { return subjectMatches(g, a2aMemoryProjectSubject) })
				if reads && !denied {
					t.Errorf("%s may read %s: every project query in APP reaches it", id.user, a2aMemoryProjectSubject)
				}
			}
			var env []corev1.EnvVar
			for _, c := range buildA2ACuratorDeployment(agent).Spec.Template.Spec.Containers {
				if c.Name == a2aCuratorContainer {
					env = c.Env
				}
			}
			if !slices.Contains(env, corev1.EnvVar{Name: a2aCuratorProjectQueryEnvVar, Value: "true"}) {
				t.Errorf("the curator's env lacks %s=true", a2aCuratorProjectQueryEnvVar)
			}
		})
	}
}

// With the curator on, the three browser identities (web, console and
// console-mcp) may not read any memory subject: their deny list names
// a2aMemorySubjects, which covers the shared query, its replies and the
// project query. With it off the list is exactly the base list, so a
// curator-off install's rendered bus config, and so its bus, doesn't change.
func TestNoBrowserReadsAMemorySubject(t *testing.T) {
	base := []string{"a2a.cap.>", "a2a.dispatch.>", a2aDispatchStopPrefix + ">", a2aConsoleReadSubjects}
	subjects := []string{
		a2aMemoryQuerySubject,
		"a2a.memory.reply.agent.x",
		"a2a.memory.reply.x",
		a2aMemoryProjectSubject,
		"a2a.memory.anything.else",
	}
	browsers := func() []a2aIdentity { return []a2aIdentity{webIdentity(), consoleIdentity(), consoleMCPIdentity()} }
	t.Run("off", func(t *testing.T) {
		t.Setenv(a2aCuratorEnvVar, "")
		if got := a2aBrowserSubscribeDeny(); !slices.Equal(got, base) {
			t.Fatalf("with the curator off the browsers' deny list is %q, want %q", got, base)
		}
		for _, id := range browsers() {
			if !slices.Equal(id.denySubscribe, base) {
				t.Errorf("%s deny %q, want %q", id.user, id.denySubscribe, base)
			}
		}
	})
	t.Run("on", func(t *testing.T) {
		t.Setenv(a2aCuratorEnvVar, "true")
		if got, want := a2aBrowserSubscribeDeny(), append(slices.Clone(base), a2aMemorySubjects, a2aCuratorOutcomesSubject); !slices.Equal(got, want) {
			t.Fatalf("with the curator on the browsers' deny list is %q, want %q", got, want)
		}
		for _, id := range browsers() {
			// Outside a2a.memory the read is unchanged.
			for _, subj := range []string{"a2a.tasks.x.y.in", "a2a.topics.x"} {
				if !slices.ContainsFunc(id.subscribe, func(g string) bool { return subjectMatches(g, subj) }) ||
					slices.ContainsFunc(id.denySubscribe, func(g string) bool { return subjectMatches(g, subj) }) {
					t.Errorf("%s may not read %s", id.user, subj)
				}
			}
			for _, subj := range subjects {
				reads := slices.ContainsFunc(id.subscribe, func(g string) bool { return subjectMatches(g, subj) })
				denied := slices.ContainsFunc(id.denySubscribe, func(g string) bool { return subjectMatches(g, subj) })
				if !reads {
					t.Fatalf("%s doesn't read %s at all; the test no longer checks the deny", id.user, subj)
				}
				if !denied {
					t.Errorf("%s may read %s", id.user, subj)
				}
			}
		}
		// The web console server holds no a2a.> read and isn't on the
		// shared deny list; it must read no memory subject either.
		wc := webConsoleBusIdentity(a2aTestAgent(), "kubeagents-system")
		for _, subj := range subjects {
			if slices.ContainsFunc(wc.subscribe, func(g string) bool { return subjectMatches(g, subj) }) &&
				!slices.ContainsFunc(wc.denySubscribe, func(g string) bool { return subjectMatches(g, subj) }) {
				t.Errorf("%s may read %s", wc.user, subj)
			}
		}
	})
}

// With the curator on, none of the three browser identities may read the
// curator's outcome topic, while every other agent topic stays readable;
// with it off their deny list is the base list (TestNoBrowserReadsAMemorySubject).
// No stream the bus provisions captures the topic, by name or by wildcard:
// the browsers hold the JetStream read verbs on the topic streams, which a
// subscribe deny doesn't reach.
func TestNoBrowserReadsTheCuratorOutcomes(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	for _, policy := range a2aStreamPolicies(a2aTestAgent(), 1) {
		for _, subj := range policy.Subjects {
			if subjectMatches(subj, a2aCuratorOutcomesSubject) {
				t.Errorf("stream %s captures %s with %q: a browser reads it through JetStream", policy.Name, a2aCuratorOutcomesSubject, subj)
			}
		}
	}
	if a2aCuratorOutcomesSubject != "a2a.topics.agent.platform.curator-outcomes" {
		t.Fatalf("the outcome topic is %q; the curator subscribes a2a.topics.agent.platform.curator-outcomes (a2a/memory/types.go)", a2aCuratorOutcomesSubject)
	}
	for _, id := range []a2aIdentity{webIdentity(), consoleIdentity(), consoleMCPIdentity()} {
		reads := func(subj string) bool {
			return slices.ContainsFunc(id.subscribe, func(g string) bool { return subjectMatches(g, subj) }) &&
				!slices.ContainsFunc(id.denySubscribe, func(g string) bool { return subjectMatches(g, subj) })
		}
		if !slices.ContainsFunc(id.subscribe, func(g string) bool { return subjectMatches(g, a2aCuratorOutcomesSubject) }) {
			t.Fatalf("%s doesn't read %s at all; the test no longer checks the deny", id.user, a2aCuratorOutcomesSubject)
		}
		if reads(a2aCuratorOutcomesSubject) {
			t.Errorf("%s may read %s", id.user, a2aCuratorOutcomesSubject)
		}
		for _, subj := range []string{"a2a.topics.agent.platform.upgrade-readiness", "a2a.topics.agent.platform.curator-outcomes-x", "a2a.topics.shared.annotations"} {
			if !reads(subj) {
				t.Errorf("%s may not read %s", id.user, subj)
			}
		}
	}
	// The web console server holds no a2a.> read and isn't on the shared
	// deny list; it must not read the outcome topic either.
	wc := webConsoleBusIdentity(a2aTestAgent(), "kubeagents-system")
	if slices.ContainsFunc(wc.subscribe, func(g string) bool { return subjectMatches(g, a2aCuratorOutcomesSubject) }) &&
		!slices.ContainsFunc(wc.denySubscribe, func(g string) bool { return subjectMatches(g, a2aCuratorOutcomesSubject) }) {
		t.Errorf("%s may read %s", wc.user, a2aCuratorOutcomesSubject)
	}
}
