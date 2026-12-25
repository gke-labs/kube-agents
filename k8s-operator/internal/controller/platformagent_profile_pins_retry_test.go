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
	"errors"
	"fmt"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// pinRereadCounter counts the Gets of an AgentProfile through it and fails
// each with err when err is set.
type pinRereadCounter struct {
	client.Reader
	gets int
	err  error
}

func (r *pinRereadCounter) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
		r.gets++
		if r.err != nil {
			return r.err
		}
	}
	return r.Reader.Get(ctx, key, obj, opts...)
}

// pinConflict is the API server's conflict on a dry-run at a resourceVersion
// that is no longer the stored one.
func pinConflict(profile string) error {
	return apierrors.NewConflict(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, profile, errors.New("the object has been modified"))
}

// A dry-run, the probe or the empty one, that meets a conflict re-reads the
// profile once through the uncached reader and checks again: a conflict on
// the first try and none on the second reads in force; a second conflict,
// or a failed re-read, reads not in force; and with no conflict there is no
// re-read.
func TestAPinDryRunConflictRereadsTheProfileOnce(t *testing.T) {
	pin := helpersProfilePin
	// firstOnly answers the first call with a conflict and every later one
	// with then.
	firstOnly := func(then func(string) error) func(string) error {
		calls := 0
		return func(profile string) error {
			calls++
			if calls == 1 {
				return pinConflict(profile)
			}
			return then(profile)
		}
	}
	refusedByPin := func(profile string) error { return pinProbeRefusal(profile, pin.policy) }
	for _, c := range []struct {
		name       string
		faults     pinFaults
		rereadErr  error
		wantReads  int
		wantProbes int
		why        string
	}{
		{name: "no conflict", wantReads: 0, wantProbes: 1},
		{name: "the probe conflicts once", faults: pinFaults{probe: firstOnly(refusedByPin)}, wantReads: 1, wantProbes: 2},
		{name: "the probe conflicts twice", faults: pinFaults{probe: func(profile string) error { return pinConflict(profile) }}, wantReads: 1, wantProbes: 2,
			why: fmt.Sprintf(profilePinDryRunStale, pin.profile)},
		{name: "the empty dry-run conflicts twice", faults: pinFaults{dryRun: pinConflict(pin.profile)}, wantReads: 1, wantProbes: 2,
			why: fmt.Sprintf(profilePinDryRunStale, pin.profile)},
		{name: "the re-read fails", faults: pinFaults{probe: firstOnly(refusedByPin)}, rereadErr: apierrors.NewServiceUnavailable("busy"), wantReads: 1, wantProbes: 1,
			why: "could not read the AgentProfile " + pin.profile},
		{name: "the profile gone at the re-read", faults: pinFaults{probe: firstOnly(refusedByPin)}, rereadErr: apierrors.NewNotFound(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, pin.profile), wantReads: 1, wantProbes: 1,
			why: "AgentProfile " + pin.profile + " is not in the cluster"},
	} {
		t.Run(c.name, func(t *testing.T) {
			pinRepositories(t)
			policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
			counts := &pinCounts{}
			cl := pinClient(t, c.faults, counts, policy, binding, pinnedHelpersProfileFor(t))
			fresh := &pinRereadCounter{Reader: cl, err: c.rereadErr}
			checker := profilePinChecker{policies: cl, profiles: cl, fresh: fresh}
			read := checker.read(context.Background(), pinTestNS, pin)
			if fresh.gets != c.wantReads || counts.probes != c.wantProbes {
				t.Errorf("%d re-reads and %d probes, want %d and %d", fresh.gets, counts.probes, c.wantReads, c.wantProbes)
			}
			if c.why == "" {
				if !read.inForce() {
					t.Errorf("read = %+v, want in force", read)
				}
				return
			}
			if read.inForce() || !strings.Contains(read.notInForce, c.why) {
				t.Errorf("read = %+v, want not in force, naming %q", read, c.why)
			}
		})
	}
}
