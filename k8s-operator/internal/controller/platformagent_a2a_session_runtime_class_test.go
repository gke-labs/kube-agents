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
	"go/ast"
	"go/parser"
	"go/token"
	"path/filepath"
	"strconv"
	"testing"

	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestTheSessionRuntimeClassReachesTheGatewayOnlyWhenSet verifies that
// spec.harness.experimental.shellSandbox.runtimeClassName goes to the A2A
// gateway as A2A_SESSION_RUNTIME_CLASS when non-empty, stays absent when unset
// or empty, and never reads spec.deployment.availability.runtimeClassName.
func TestTheSessionRuntimeClassReachesTheGatewayOnlyWhenSet(t *testing.T) {
	const (
		gvisorRuntimeClass  = "gvisor"
		gatewayRuntimeClass = "gateway-only-runtime"
	)
	for _, tc := range []struct {
		name               string
		sandboxRuntime     *string
		gatewayRuntime     *string
		wantValue          string
		wantEnvVarRendered bool
	}{
		{name: "no shellSandbox", wantEnvVarRendered: false},
		{name: "shellSandbox empty runtimeClassName", sandboxRuntime: ptr.To(""), wantEnvVarRendered: false},
		{name: "shellSandbox gvisor", sandboxRuntime: ptr.To(gvisorRuntimeClass), wantValue: gvisorRuntimeClass, wantEnvVarRendered: true},
		{name: "deployment availability runtimeClassName does not leak to sessions", gatewayRuntime: ptr.To(gatewayRuntimeClass), wantEnvVarRendered: false},
		{name: "shellSandbox wins over deployment availability", sandboxRuntime: ptr.To(gvisorRuntimeClass), gatewayRuntime: ptr.To(gatewayRuntimeClass), wantValue: gvisorRuntimeClass, wantEnvVarRendered: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			if tc.sandboxRuntime != nil {
				if agent.Spec.Harness == nil {
					agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
				}
				agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
					ShellSandbox: &agentv1alpha1.ShellSandboxSpec{
						RuntimeClassName: tc.sandboxRuntime,
					},
				}
			}
			if tc.gatewayRuntime != nil {
				if agent.Spec.Deployment == nil {
					agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
				}
				agent.Spec.Deployment.Availability = &agentv1alpha1.AvailabilitySpec{
					RuntimeClassName: tc.gatewayRuntime,
				}
			}
			gw := buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0]
			var got string
			var set bool
			for _, e := range gw.Env {
				if e.Name == a2aSessionRuntimeClassEnvVar {
					got, set = e.Value, true
				}
			}
			if set != tc.wantEnvVarRendered || got != tc.wantValue {
				t.Errorf("%s set=%v %q, want set=%v %q", a2aSessionRuntimeClassEnvVar, set, got, tc.wantEnvVarRendered, tc.wantValue)
			}
		})
	}
}

// TestA2ASessionRuntimeClassEnvIsTheGateways holds a2aSessionRuntimeClassEnvVar
// equal to a2a/gateway's envSessionRuntimeClass across the two Go modules.
func TestA2ASessionRuntimeClassEnvIsTheGateways(t *testing.T) {
	const gatewayConst = "envSessionRuntimeClass"
	file := filepath.Join("..", "..", "..", "a2a", "gateway", "config.go")
	parsed, err := parser.ParseFile(token.NewFileSet(), file, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, decl := range parsed.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok || gen.Tok != token.CONST {
			continue
		}
		for _, spec := range gen.Specs {
			values := spec.(*ast.ValueSpec)
			for i, ident := range values.Names {
				if ident.Name != gatewayConst {
					continue
				}
				lit, ok := values.Values[i].(*ast.BasicLit)
				if !ok {
					t.Fatalf("%s is not a string literal", gatewayConst)
				}
				got, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatal(err)
				}
				if got != a2aSessionRuntimeClassEnvVar {
					t.Fatalf("%s = %q in %s, operator renders %q", gatewayConst, got, file, a2aSessionRuntimeClassEnvVar)
				}
				return
			}
		}
	}
	t.Fatalf("%s not found in %s", gatewayConst, file)
}
