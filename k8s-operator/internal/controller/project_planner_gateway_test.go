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
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// gatewayProjectRecallRender is what the gateway gets for the project memory
// recall: the planner env's value and count, the gitops-state volume, whether
// the container mounts it, and whether the gateway may publish the project
// query.
func gatewayProjectRecallRender(t *testing.T, agent *agentv1alpha1.PlatformAgent) (string, int, *corev1.Volume, bool, bool) {
	t.Helper()
	spec := buildA2AGatewayDeployment(agent).Spec.Template.Spec
	var c *corev1.Container
	for i := range spec.Containers {
		if spec.Containers[i].Name == a2aGatewayContainerName {
			c = &spec.Containers[i]
		}
	}
	if c == nil {
		t.Fatal("no gateway container")
	}
	v, n := envValueCount(c.Env, a2aProjectPlannerProfileEnv)
	var vol *corev1.Volume
	for i := range spec.Volumes {
		if spec.Volumes[i].Name == a2aGatewayGitopsStateVolumeName {
			vol = &spec.Volumes[i]
		}
	}
	mounted := slices.ContainsFunc(c.VolumeMounts, func(m corev1.VolumeMount) bool {
		return m.Name == a2aGatewayGitopsStateVolumeName && m.MountPath == "/etc/gitops" && m.ReadOnly
	})
	grant := slices.Contains(gatewayIdentity(agent, agent.Namespace).publish, a2aMemoryProjectSubject)
	return v, n, vol, mounted, grant
}

// With the curator on and a planner named, the gateway gets the planner's
// name, trimmed, the managed_repos and project_repos lists and the github_host,
// served_forges and served_forge_paths keys (optional) at /etc/gitops and
// nothing else of the ConfigMap, and
// the publish grant on the project query.
func TestTheGatewayGetsTheProjectRecallInputsWhenAPlannerIsNamed(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := baseBranchAgent(projectIntegration())
	agent.Name = "test-agent"
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: " project-planner "}
	v, n, vol, mounted, grant := gatewayProjectRecallRender(t, agent)
	if n != 1 || v != "project-planner" {
		t.Errorf("gateway %s = %q (x%d), want project-planner once", a2aProjectPlannerProfileEnv, v, n)
	}
	if vol == nil || vol.ConfigMap == nil || vol.ConfigMap.Name != "test-agent-gitops-state" ||
		vol.ConfigMap.Optional == nil || !*vol.ConfigMap.Optional {
		t.Fatalf("volume = %+v, want the agent's gitops-state, optional", vol)
	}
	want := []corev1.KeyToPath{
		{Key: gitopsStateManagedReposKey, Path: gitopsStateManagedReposKey},
		{Key: gitopsStateProjectReposKey, Path: gitopsStateProjectReposKey},
		{Key: gitopsStateGitHubHostKey, Path: gitopsStateGitHubHostKey},
		{Key: gitopsStateServedForgesKey, Path: gitopsStateServedForgesKey},
		{Key: gitopsStateServedForgePathsKey, Path: gitopsStateServedForgePathsKey},
	}
	if !slices.Equal(vol.ConfigMap.Items, want) {
		t.Errorf("items = %+v, want managed_repos, project_repos, github_host, served_forges and served_forge_paths alone", vol.ConfigMap.Items)
	}
	if !mounted {
		t.Error("the gateway container doesn't mount the list read-only at /etc/gitops")
	}
	if !grant {
		t.Errorf("the gateway may not publish %s", a2aMemoryProjectSubject)
	}
}

// Without a planner, or without the curator that answers the query, the
// gateway renders as it did: no env, no mount, no grant.
func TestTheGatewayRendersAsBeforeWithoutAPlannerOrACurator(t *testing.T) {
	for name, tc := range map[string]struct {
		curator string
		spec    *agentv1alpha1.ProjectPlannerSpec
	}{
		"no planner":       {"true", nil},
		"an empty planner": {"true", &agentv1alpha1.ProjectPlannerSpec{}},
		"a blank planner":  {"true", &agentv1alpha1.ProjectPlannerSpec{Profile: "  "}},
		"no curator":       {"", &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}},
		"neither":          {"", nil},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(a2aCuratorEnvVar, tc.curator)
			agent := baseBranchAgent(projectIntegration())
			agent.Spec.ProjectPlanner = tc.spec
			v, n, vol, mounted, grant := gatewayProjectRecallRender(t, agent)
			if n != 0 || vol != nil || mounted || grant {
				t.Errorf("env %q (x%d), volume %v, mounted %v, grant %v; want none", v, n, vol != nil, mounted, grant)
			}
		})
	}
}

// No principal but the gateway may publish the project query: it is the
// subject's one asker.
func TestOnlyTheGatewayMayAskTheProjectQuery(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := baseBranchAgent(projectIntegration())
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
	ids := append(append(a2aIdentities(agent), mappedIdentities(agent)...), curatorIdentity(agent, agent.Namespace))
	for _, id := range ids {
		if id.user != "gateway" && slices.Contains(id.publish, a2aMemoryProjectSubject) {
			t.Errorf("%s may publish %s", id.user, a2aMemoryProjectSubject)
		}
	}
}

// The rendered gateway user itself, with a planner named and the curator on,
// asks the project query across the rendered import and hears the answer on
// its own inbox (_INBOX.gateway.>, the muxed reply inbox the gateway's
// connection uses), from an APP responder that may publish only the service
// replies. Without a planner, the rendered gateway may not publish it.
func TestTheRenderedGatewayAsksTheProjectQueryAcrossTheImport(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	for _, named := range []bool{true, false} {
		t.Run(map[bool]string{true: "planner named", false: "no planner"}[named], func(t *testing.T) {
			agent := a2aTestAgent()
			if named {
				agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
			}
			creds := a2aFullCreds("c", "1")
			conf := string(buildA2ANATSConfigSecret(agent, creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])
			conf = a2aWithAccountTestUser(t, conf, a2aAccountApp,
				`{ user: "project-answerer", password: "t", permissions: { publish: { allow: ["`+a2aServiceReplySubjects+`"] }, subscribe: { allow: ["`+a2aMemoryProjectSubject+`"] } } }`)
			conf = strings.Replace(conf, "\n    auth_users: [ ", "\n    auth_users: [ project-answerer, ", 1)
			routeHost := a2aNATSRoutesName(agent) + "." + agent.Namespace + ".svc:" + strconv.Itoa(a2aNATSRoutePort)
			srv := a2aStartRenderedClusterOn(t, conf, routeHost, a2aFreePort)(0, "")

			answerer, err := nats.Connect(srv.ClientURL(), nats.UserInfo("project-answerer", "t"), a2aTestBusTLS(t))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(answerer.Close)
			if _, err := answerer.Subscribe(a2aMemoryProjectSubject, func(m *nats.Msg) { _ = m.Respond([]byte("answer")) }); err != nil {
				t.Fatal(err)
			}
			if err := answerer.Flush(); err != nil {
				t.Fatal(err)
			}
			gw, err := nats.Connect(srv.ClientURL(), nats.UserInfo(a2aGatewayUser, string(creds.Data[a2aGatewayPasswordKey])),
				nats.CustomInboxPrefix("_INBOX."+a2aGatewayUser), a2aTestBusTLS(t))
			if err != nil {
				t.Fatalf("connect gateway: %v", err)
			}
			t.Cleanup(gw.Close)
			if !named {
				errs := make(chan error, 1)
				gw.SetErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
					select {
					case errs <- err:
					default:
					}
				})
				_ = gw.Publish(a2aMemoryProjectSubject, []byte("q"))
				_ = gw.Flush()
				select {
				case err := <-errs:
					if !strings.Contains(strings.ToLower(err.Error()), "permissions violation") {
						t.Fatalf("err = %v, want a permissions violation", err)
					}
				case <-time.After(5 * time.Second):
					t.Fatal("the gateway published the project query with no planner named")
				}
				return
			}
			deadline := time.Now().Add(10 * time.Second)
			for {
				msg, err := gw.Request(a2aMemoryProjectSubject, []byte("q"), time.Second)
				if err == nil {
					if string(msg.Data) != "answer" {
						t.Fatalf("answer %q", msg.Data)
					}
					return
				}
				if time.Now().After(deadline) {
					t.Fatalf("the rendered gateway got no answer: %v", err)
				}
			}
		})
	}
}
