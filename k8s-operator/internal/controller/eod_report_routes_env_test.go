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
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart turns the broker's weekday recap read on (#10605) with this
// variable in the PlatformAgent's spec.deployment.env, beside the sa-role-watch
// switch and under the same guard (charts/kube-agents/templates/
// platform-agent-cr.yaml, kube-agents.helpersScriptPinShips). The operator
// passes each to the broker container once, with an outbound proxy set or not,
// while the admission policy that pins the helpers profile is in force
// (platformagent_profile_pins.go).
const eodReportRoutesEnv = "CREDENTIAL_PROXY_EOD_REPORT_ROUTES"

func TestTheEodReportSwitchReachesTheBrokerFromDeploymentEnv(t *testing.T) {
	plain := reportStoreAgent("")
	plain.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: saRoleWatchRoutesEnv, Value: "1"},
		{Name: eodReportRoutesEnv, Value: "1"},
	}}
	pinned := credentialProxyProfileConfig{HelpersPin: profilePinRead{checked: true}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no proxy": plain, "a proxy": withProxy(plain)} {
		for _, env := range []string{saRoleWatchRoutesEnv, eodReportRoutesEnv} {
			if value, count := envValueCount(buildCredentialProxyContainerForPlugins(agent, nil, allBrokerCallersOwned, pinned, false).Env, env); count != 1 || value != "1" {
				t.Errorf("%s: the broker container has %s %d times (value %q), want once with 1", name, env, count, value)
			}
		}
	}
	off := reportStoreAgent("")
	if _, count := envValueCount(buildCredentialProxyContainerForPlugins(off, nil, allBrokerCallersOwned, pinned, false).Env, eodReportRoutesEnv); count != 0 {
		t.Errorf("the broker container has %s with no spec.deployment.env entry", eodReportRoutesEnv)
	}
}
