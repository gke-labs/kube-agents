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
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The capability bucket's age (gke-labs/kube-agents#8910).
//
// Every turn and task that needs a capability mints an entry in the `cap`
// bucket, and nothing deletes one: a KV delete is a marker that stays, and
// the bucket denies the API delete. Without an age the bucket fills, and a
// full bucket refuses every new mint. So entries age out, after the longest
// any of them can still be resolved:
//
//   - a chat or session turn: the gateway's task deadline (30 minutes by
//     default), or a reused session pod's lifetime (4 hours); both are under
//     the 7-day floor, a2aCapBucketMinAge;
//   - a profile task: the time its submission may wait to be dispatched,
//     which is the profile's queue timeout, or the submit stream's retention
//     if that is shorter, plus the install's task deadline cap, which every
//     profile task's deadline is clamped to (resolveProfileMaxTaskDeadline).
//
// The bound is the longest of those plus an hour, and never below the floor.
// It only rises on the live bucket: the provision Job raises the bucket's age
// to it and never lowers it, since lowering an age drops entries at once.

// a2aCapBucketAgeMargin is what the bound adds to the longest use.
const a2aCapBucketAgeMargin = time.Hour

// a2aCapBucketAge is the capability bucket's age bound for agent and its
// bound profiles, and the profile whose queue timeout drove it past the floor
// ("" when the floor holds). A profile's queue timeout is clamped to the
// submit stream's effective retention (dispatchSubmitRetentionSeconds, at
// most a year), since no submission waits longer than the stream keeps it, so
// the bound is at most that retention plus the task deadline cap and the
// margin. A profile author who raises a queue timeout raises the bound, which
// costs only the bucket's bytes.
func a2aCapBucketAge(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (time.Duration, string) {
	retention := time.Duration(dispatchSubmitRetentionSeconds(agent)) * time.Second
	deadline := resolveProfileMaxTaskDeadline(agent)
	bound, driver := a2aCapBucketMinAge, ""
	for i := range profiles {
		wait := min(time.Duration(profiles[i].QueueTimeout())*time.Second, retention)
		if use := wait + deadline + a2aCapBucketAgeMargin; use > bound {
			bound, driver = use, profiles[i].Name
		}
	}
	return bound, driver
}

// a2aCapBucketAgeFor is a2aCapBucketAge over agent's bound profiles, listed
// as the bus reconcile lists them, for the places that name the provision
// Job outside that pass. The same inputs give the same age, and so the same
// Job name.
func (r *PlatformAgentReconciler) a2aCapBucketAgeFor(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (time.Duration, error) {
	var profiles []agentv1alpha1.AgentProfile
	if !r.agentProfilesUnreadable {
		var err error
		if profiles, err = boundAgentProfiles(ctx, r.Client, agent, r.tiersUnreadable); err != nil {
			return 0, err
		}
	}
	age, _ := a2aCapBucketAge(agent, profiles)
	return age, nil
}
