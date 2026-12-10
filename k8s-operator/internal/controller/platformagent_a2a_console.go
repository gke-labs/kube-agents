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
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A console is removed (#8701); the web console is the supported web
// interface. An install upgraded from a release that ran it still holds the
// console server's Deployment, its Service and its deny-all fence, and may
// hold the A2AConsole condition. The operator no longer renders any of them,
// and owner references only fire when the PlatformAgent itself goes, so
// removeRetiredA2AConsole deletes the ones this PlatformAgent controls and
// clearRetiredA2AConsoleCondition drops the condition. Both run on every pass
// and are no-ops once the objects and the condition are gone.
//
// The console's bus login stays reserved: consoleIdentity keeps its name in
// a2aIdentities, so no narrowed pod can be named after it, and nats.conf
// renders no login for it (consoleLoginWithheld).
//
// An older operator, after a rollback, renders the console again from its own
// pinned a2a-console tag.
const (
	a2aConsoleNameSuffix   = "-a2a-console"
	a2aConsoleNetpolSuffix = "-a2a-console-netpol"
	// a2aConsoleFenceIndex is the fence's place in a2aRetiredConsoleObjects.
	a2aConsoleFenceIndex = 2

	a2aConsoleCondition = "A2AConsole"
)

func a2aConsoleName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aConsoleNameSuffix
}

func a2aConsoleNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aConsoleNetpolSuffix
}

// a2aRetiredConsoleObjects names the console server's objects: the server,
// its Service, then its fence (at a2aConsoleFenceIndex).
func (r *PlatformAgentReconciler) a2aRetiredConsoleObjects(agent *agentv1alpha1.PlatformAgent) []a2aTeardownEntry {
	ns := agent.Namespace
	return []a2aTeardownEntry{
		{&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: a2aConsoleName(agent), Namespace: ns}}, r.Client},
		{&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: a2aConsoleName(agent), Namespace: ns}}, r.Client},
		{&networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aConsoleNetpolName(agent), Namespace: ns}}, r.Client},
	}
}

// removeRetiredA2AConsole deletes the console server's Deployment and Service
// when this PlatformAgent controls them, and its fence once no console pod is
// left: Delete returns before the pod exits, so the fence waits for a later
// pass rather than leaving a terminating pod unfenced, as removeA2AMCP's does.
// An object under one of these names that this PlatformAgent doesn't control
// is left alone (deleteA2AObjectIfOwned). The pod list runs only while a fence
// of ours stands.
func (r *PlatformAgentReconciler) removeRetiredA2AConsole(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	noPodLeft := func() (bool, error) {
		pods := &corev1.PodList{}
		if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace),
			client.MatchingLabels{"app": a2aConsoleName(agent)}); err != nil {
			return false, fmt.Errorf("failed to list the A2A console's pods: %w", err)
		}
		return len(pods.Items) == 0, nil
	}
	for i, entry := range r.a2aRetiredConsoleObjects(agent) {
		var ready func() (bool, error)
		if i == a2aConsoleFenceIndex {
			ready = noPodLeft
		}
		if err := r.deleteA2AObjectIfOwned(ctx, agent, entry.obj, entry.reader, ready); err != nil {
			return fmt.Errorf("failed to remove the retired A2A console's %T: %w", entry.obj, err)
		}
	}
	return nil
}

// clearRetiredA2AConsoleCondition drops the A2AConsole condition an older
// operator wrote, which said why the console wasn't run.
func (r *PlatformAgentReconciler) clearRetiredA2AConsoleCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if meta.RemoveStatusCondition(&agent.Status.Conditions, a2aConsoleCondition) {
		return r.Status().Update(ctx, agent)
	}
	return nil
}
