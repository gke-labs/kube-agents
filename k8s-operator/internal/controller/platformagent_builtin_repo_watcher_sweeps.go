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
	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// repoWatcherJob is the Hermes cron job whose sweeps the helpers rows of
// #9951 and its siblings replace. It leaves the image's roster only once all
// of its sweeps have live homes (decided on #9951): there is no per-sweep stand-down.
const repoWatcherJob = "github-repo-watcher"

// repoWatcherSweepRowLive is whether a helpers row that replaces one of the
// watcher's sweeps renders live rather than as its canary. That's only when
// this release's image no longer ships the watcher in its cron roster
// (imageCronJobIDs, held to the roster file by
// TestImageCronJobIDsMatchTheShippedRoster), and the agent image the operator
// renders is the one it ships (hermesCronAgentImageVerified). An older image
// pinned through spec.deployment may still run the watcher's sweeps, and a
// live row must never run beside one. A rollback to a release that ships the
// watcher renders the canary again, and the unknown live row is removed.
// Every such row calls this one predicate, so they go live together.
//
// Two things this can't see, for the release that drops the watcher:
//   - an upgraded agent volume keeps its own copy of the roster, which the
//     entrypoint's sync never prunes, so that release must also retire the
//     watcher there (--cron-retire); TestTheWatcherLeavesTheVolumeWhenItLeavesTheRoster
//     fails until it does;
//   - while the agent Deployment rolls from the previous image, its old pod can
//     still run the watcher for one tick beside the live row (one possible
//     double dream; each keeps its own state, so neither moves the other's cursor).
func repoWatcherSweepRowLive(agent *agentv1alpha1.PlatformAgent) bool {
	if imageCronJob(repoWatcherJob) {
		return false
	}
	verified, _ := hermesCronAgentImageVerified(resolveAgentImage(agent.Spec.Deployment, defaultPlatformAgentImage()))
	return verified
}
