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

// The findings listener: the broker's door to the findings routes of Session
// KV (docs/designs/platform-as-profile-state-homes.md, question 2), to its
// read of the events ledger (GET /v1/events) and to its insert of a post-merge
// record (POST /v1/post-merge/records), each with a key of its own.
//
// The image holds the listener (agents/platform/scripts/findings_listener.py)
// and its start (start_findings_listener in start-services.sh), which runs it
// in agent-api-auth only when FINDINGS_LISTENER_ENABLED is 1. The operator
// does not set that switch, and it renders nothing for the listener (no port,
// no Service, no NetworkPolicy rule) and nothing for the broker's relay to it
// (no address, no token).
//
// What this file holds is the other half: the listener's names and the
// broker's two names for the findings read are reserved, so
// mergeCredentialProxyEnv drops them from spec.deployment.env.

const (
	// On agent-api-auth: the switch start-services.sh reads, the one subject
	// the listener accepts, and the name prefix of the broker Deployment's
	// pods (see auditReportStoreAllowedPodPrefixEnv for why the subject alone
	// is not the broker).
	findingsListenerEnabledEnv          = "FINDINGS_LISTENER_ENABLED"
	findingsListenerAllowedSubjectEnv   = "FINDINGS_LISTENER_ALLOWED_SUBJECT"
	findingsListenerAllowedPodPrefixEnv = "FINDINGS_LISTENER_ALLOWED_POD_PREFIX"
	// The variable the listener reads its key from. The listener's start
	// (findings_key.py) derives the value from the Session KV key and sets it
	// for the listener's process alone.
	findingsListenerKeyEnv = "FINDINGS_LISTENER_API_KEY"
	// The variable the listener reads the events key from: the key of its
	// second family, GET /v1/events. The same start sets it, in the same way.
	findingsListenerEventsKeyEnv = "FINDINGS_LISTENER_EVENTS_API_KEY"
	// The variable the listener reads the record insert key from: the key of
	// its third family, POST /v1/post-merge/records. The same start sets it,
	// in the same way.
	findingsListenerRecordInsertKeyEnv = "FINDINGS_LISTENER_RECORD_INSERT_API_KEY"

	// On the broker: the name the broker reads the listener's address from
	// (FINDINGS_LISTENER_URL_ENV in credential_proxy.py).
	findingsListenerURLEnv = "FINDINGS_LISTENER_URL"
	// And the name it reads the read allowlist from: the pairs of a profile
	// and a stream whose runs may read findings (FINDINGS_READ_PAIRS_ENV).
	findingsReadPairsEnv = "CREDENTIAL_PROXY_FINDINGS_READ_PAIRS"
)

// findingsListenerEnvNames are reserved in mergeCredentialProxyEnv:
// spec.deployment.env reaches agent-api-auth, and the switch, the subject and
// the pod-name prefix of the listener are not values for a CR to set. The
// names of the three keys are reserved too: the listener's start sets them.
var findingsListenerEnvNames = []string{
	findingsListenerEnabledEnv,
	findingsListenerAllowedSubjectEnv,
	findingsListenerAllowedPodPrefixEnv,
	findingsListenerKeyEnv,
	findingsListenerEventsKeyEnv,
	findingsListenerRecordInsertKeyEnv,
}

// findingsReadEnvNames are the broker's two names, reserved in
// mergeCredentialProxyEnv on every install: spec.deployment.env reaches the
// broker and its exec tier, and a CR names neither the listener's address
// nor the pairs that read findings.
var findingsReadEnvNames = []string{
	findingsListenerURLEnv,
	findingsReadPairsEnv,
}
